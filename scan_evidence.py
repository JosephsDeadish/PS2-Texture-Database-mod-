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


def _safe_catalog_text(value: Any, *, limit: int = _MAX_TEXT_LENGTH) -> str:
    """Keep bounded labels while rejecting values that look like local paths."""
    if not isinstance(value, str):
        return ""
    clean = value.strip()
    if (
        not clean or len(clean) > limit or any(ord(char) < 32 for char in clean)
        or "/" in clean or "\\" in clean
        or re.match(r"^[A-Za-z]:", clean)
    ):
        return ""
    return clean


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
            "target_documentation": {
                "status": "unavailable",
                "categories": [],
                "associations": [],
                "entity_relationships": [],
                "lod_family_members": [],
                "texture_relationships": [],
                "truncated": False,
            },
            "version_context": [],
            "image_content_status": (
                "not_requested" if not include_image_content else "unavailable"
            ),
            "image_content_suggestions": [],
            "semantic_suggestions": [],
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
                          classification_status,dump_organization,
                          replacement_location,workflow_status,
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
            result["version_context"] = [
                {
                    "version_id": row["id"],
                    **(
                        {"classification": row["classification"]}
                        if row["classification_status"] == "confirmed" else {}
                    ),
                    "classification_status": row["classification_status"],
                    **(
                        {
                            "dump_organization": row["dump_organization"],
                            "replacement_location": row["replacement_location"],
                        }
                        if row["workflow_status"] == "confirmed" else {}
                    ),
                    "workflow_status": row["workflow_status"],
                    "confirmation_status": "confirmed",
                }
                for row in versions[:self.max_candidates]
                if (
                    row["classification_status"] == "confirmed"
                    or row["workflow_status"] == "confirmed"
                )
            ]
            result["target_documentation"] = self._target_documentation(
                catalog, target_id, release_id,
            )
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

    def _target_documentation(
        self, catalog: SQLiteCatalog, texture_id: str, release_id: str,
    ) -> dict[str, Any]:
        """Read only bounded, explicitly confirmed, path-free target documentation."""
        cap = self.max_candidates
        categories = catalog.connection.execute(
            """SELECT c.id,c.name
               FROM texture_categories tc
               JOIN categories c ON c.id=tc.category_id
               WHERE tc.texture_id=? AND tc.confirmation_status='confirmed'
               ORDER BY c.id LIMIT ?""",
            (texture_id, cap + 1),
        ).fetchall()
        associations = catalog.connection.execute(
            """SELECT a.entity_id,e.name AS entity_name,et.name AS entity_type,
                      r.name AS role,a.usage_context
               FROM texture_entity_associations a
               JOIN entities e ON e.id=a.entity_id
               JOIN entity_types et ON et.id=e.entity_type_id
               JOIN texture_roles r ON r.id=a.role_id
               WHERE a.texture_id=? AND a.confirmation_status='confirmed'
                 AND e.confirmation_status='confirmed'
               ORDER BY a.entity_id,r.name COLLATE NOCASE,a.usage_context LIMIT ?""",
            (texture_id, cap + 1),
        ).fetchall()
        truncated = len(categories) > cap or len(associations) > cap
        category_items = [
            {"category_id": row["id"], "name": _safe_catalog_text(row["name"]),
             "confirmation_status": "confirmed"}
            for row in categories[:cap]
        ]
        association_items = []
        entity_ids = []
        for row in associations[:cap]:
            entity_name = _safe_catalog_text(row["entity_name"])
            entity_type = _safe_catalog_text(row["entity_type"])
            role = _safe_catalog_text(row["role"])
            context = _safe_catalog_text(row["usage_context"])
            if not entity_name or not entity_type or not role:
                continue
            entity_ids.append(row["entity_id"])
            association_items.append({
                "entity_id": row["entity_id"],
                "entity_name": entity_name,
                "entity_type": entity_type,
                "role": role,
                "usage_context": context,
                "confirmation_status": "confirmed",
            })

        relationships: list[dict[str, Any]] = []
        if entity_ids:
            placeholders = ",".join("?" for _ in entity_ids)
            rows = catalog.connection.execute(
                f"""SELECT r.source_entity_id,r.target_entity_id,r.relation_type,
                           source.name AS source_name,target.name AS target_name
                    FROM entity_relationships r
                    JOIN entities source ON source.id=r.source_entity_id
                    JOIN entities target ON target.id=r.target_entity_id
                    WHERE source.confirmation_status='confirmed'
                      AND target.confirmation_status='confirmed'
                      AND EXISTS(
                          SELECT 1 FROM entity_games eg
                          WHERE eg.entity_id=source.id AND eg.game_id=?
                      )
                      AND EXISTS(
                          SELECT 1 FROM entity_games eg
                          WHERE eg.entity_id=target.id AND eg.game_id=?
                      )
                      AND (r.source_entity_id IN ({placeholders})
                           OR r.target_entity_id IN ({placeholders}))
                    ORDER BY r.relation_type,r.source_entity_id,r.target_entity_id
                    LIMIT ?""",
                (release_id, release_id, *entity_ids, *entity_ids, cap + 1),
            ).fetchall()
            truncated |= len(rows) > cap
            relationships = [
                {
                    "source_entity_id": row["source_entity_id"],
                    "source_entity_name": _safe_catalog_text(row["source_name"]),
                    "target_entity_id": row["target_entity_id"],
                    "target_entity_name": _safe_catalog_text(row["target_name"]),
                    "relation_type": _safe_catalog_text(row["relation_type"]),
                    "confirmation_status": "confirmed",
                }
                for row in rows[:cap]
                if (
                    _safe_catalog_text(row["source_name"])
                    and _safe_catalog_text(row["target_name"])
                    and _safe_catalog_text(row["relation_type"])
                )
            ]

        lod_members: list[dict[str, Any]] = []
        lod_entity_ids = [
            row["entity_id"] for row in associations[:cap]
            if _safe_catalog_text(row["entity_type"]).casefold() == "lod family"
        ]
        if lod_entity_ids:
            placeholders = ",".join("?" for _ in lod_entity_ids)
            rows = catalog.connection.execute(
                f"""SELECT DISTINCT t.id,t.pcsx2_identifier,t.pcsx2_filename
                    FROM texture_entity_associations a
                    JOIN textures t ON t.id=a.texture_id
                    JOIN entities e ON e.id=a.entity_id
                    JOIN entity_types et ON et.id=e.entity_type_id
                    WHERE t.game_id=? AND a.confirmation_status='confirmed'
                      AND e.confirmation_status='confirmed'
                      AND et.name='LOD family' COLLATE NOCASE
                      AND a.texture_id<>?
                      AND a.entity_id IN ({placeholders})
                    ORDER BY t.id LIMIT ?""",
                (release_id, texture_id, *lod_entity_ids, cap + 1),
            ).fetchall()
            truncated |= len(rows) > cap
            lod_members = [
                {
                    "texture_id": row["id"],
                    "pcsx2_identifier": _safe_catalog_text(row["pcsx2_identifier"]),
                    "file_name": _safe_catalog_text(row["pcsx2_filename"]),
                    "confirmation_status": "confirmed",
                }
                for row in rows[:cap]
                if (
                    _safe_catalog_text(row["pcsx2_identifier"])
                    and _safe_catalog_text(row["pcsx2_filename"])
                )
            ]

        texture_rows = catalog.connection.execute(
            """SELECT r.relation_type,t.id AS related_texture_id,
                      t.pcsx2_identifier,t.pcsx2_filename
               FROM texture_relationships r
               JOIN textures source ON source.id=r.source_texture_id
               JOIN textures t ON t.id=CASE WHEN r.source_texture_id=?
                                            THEN r.target_texture_id
                                            ELSE r.source_texture_id END
               WHERE (r.source_texture_id=? OR r.target_texture_id=?)
                 AND source.game_id=(SELECT game_id FROM textures WHERE id=?)
                 AND t.game_id=source.game_id
                 AND r.relation_type IN ('variant_of','lod_rejected')
               ORDER BY r.relation_type,t.id LIMIT ?""",
            (texture_id, texture_id, texture_id, texture_id, cap + 1),
        ).fetchall()
        truncated |= len(texture_rows) > cap
        texture_relationships = [
            {
                "related_texture_id": row["related_texture_id"],
                "pcsx2_identifier": _safe_catalog_text(row["pcsx2_identifier"]),
                "file_name": _safe_catalog_text(row["pcsx2_filename"]),
                "relation_type": row["relation_type"],
                "confirmation_status": "confirmed",
            }
            for row in texture_rows[:cap]
            if (
                _safe_catalog_text(row["pcsx2_identifier"])
                and _safe_catalog_text(row["pcsx2_filename"])
            )
        ]
        has_documentation = bool(
            category_items or association_items or relationships
            or lod_members or texture_relationships
        )
        return {
            "status": "confirmed" if has_documentation else "undocumented",
            "categories": category_items,
            "associations": association_items,
            "entity_relationships": relationships,
            "lod_family_members": lod_members,
            "texture_relationships": texture_relationships,
            "truncated": truncated,
        }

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
        if self._staged_hashes_disagree(record, fingerprint):
            result["image_content_status"] = "stale_scan_hash"
            return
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
        result["semantic_suggestions"] = self._suggest_confirmed_semantics(
            catalog, fingerprint, examples, release_id,
        )
        result["image_content_status"] = (
            "candidates" if result["image_content_suggestions"] else "no_candidates"
        )

    @staticmethod
    def _staged_hashes_disagree(
        record: dict[str, Any], fingerprint: dict[str, Any],
    ) -> bool:
        """Reject image suggestions when any recorded scan digest is stale."""
        aliases = {
            "file_sha256": "file_sha256",
            "decoded_pixel_hash": "rgba_sha256",
            "rgb_hash": "rgb_sha256",
            "alpha_hash": "alpha_sha256",
            "perceptual_hash": "phash64",
        }
        available: dict[str, str] = {}
        items = fingerprint.get("fingerprints")
        if isinstance(items, (list, tuple)):
            for item in islice(items, 16):
                if isinstance(item, dict):
                    algorithm, digest = item.get("algorithm"), item.get("digest")
                    if isinstance(algorithm, str) and isinstance(digest, str):
                        available[algorithm] = digest.strip().lower()
        if isinstance(fingerprint.get("file_sha256"), str):
            available["file_sha256"] = fingerprint["file_sha256"].strip().lower()

        for field, algorithm in aliases.items():
            raw = record.get(field)
            if raw in (None, ""):
                continue
            if not isinstance(raw, str):
                return True
            expected_length = 16 if field == "perceptual_hash" else 64
            staged = raw.strip().lower()
            if (
                len(staged) != expected_length
                or not re.fullmatch(r"[0-9a-f]+", staged)
            ):
                return True
            if staged != available.get(algorithm, ""):
                return True
        return False

    def _suggest_confirmed_semantics(
        self,
        catalog: SQLiteCatalog,
        fingerprint: dict[str, Any],
        examples: list[dict[str, Any]],
        release_id: str,
    ) -> list[dict[str, Any]]:
        """Suggest shared metadata only after multiple strong same-release matches."""
        from image_fingerprints import hamming_distance

        def digests(value: Any) -> dict[str, str]:
            found: dict[str, str] = {}
            if not isinstance(value, dict):
                return found
            items = value.get("fingerprints")
            if not isinstance(items, (list, tuple)):
                return found
            for item in islice(items, 16):
                if not isinstance(item, dict):
                    continue
                algorithm, digest = item.get("algorithm"), item.get("digest")
                expected = 64 if algorithm == "rgba_sha256" else 16 if algorithm == "phash64" else 0
                if (
                    expected and isinstance(digest, str) and len(digest) == expected
                    and re.fullmatch(r"[0-9a-fA-F]+", digest)
                ):
                    found[algorithm] = digest.lower()
            return found

        staged_digests = digests(fingerprint)
        matched_examples: dict[str, dict[str, Any]] = {}
        for example in islice(examples, 64):
            if (
                not isinstance(example, dict)
                or example.get("release_id") != release_id
                or example.get("classification_status") != "confirmed"
            ):
                continue
            texture_id = example.get("texture_id")
            example_digests = digests(example.get("fingerprint"))
            exact_pixels = (
                staged_digests.get("rgba_sha256")
                and staged_digests["rgba_sha256"] == example_digests.get("rgba_sha256")
            )
            close_perceptual = False
            if (
                not exact_pixels and staged_digests.get("phash64")
                and example_digests.get("phash64")
            ):
                try:
                    close_perceptual = hamming_distance(
                        staged_digests["phash64"], example_digests["phash64"],
                    ) <= 4
                except (TypeError, ValueError):
                    close_perceptual = False
            if isinstance(texture_id, str) and (exact_pixels or close_perceptual):
                matched_examples[texture_id] = example

        if len(matched_examples) < 2:
            return []
        candidate_ids = sorted(matched_examples)
        candidate_placeholders = ",".join("?" for _ in candidate_ids)
        category_rows = catalog.connection.execute(
            f"""SELECT tc.texture_id,tc.category_id
                FROM texture_categories tc
                JOIN textures t ON t.id=tc.texture_id
                WHERE t.game_id=? AND tc.confirmation_status='confirmed'
                  AND tc.texture_id IN ({candidate_placeholders})
                ORDER BY tc.texture_id,tc.category_id LIMIT 201""",
            (release_id, *candidate_ids),
        ).fetchall()
        categories_by_texture: dict[str, set[str]] = {}
        for row in category_rows:
            categories_by_texture.setdefault(row["texture_id"], set()).add(
                row["category_id"],
            )
        matched_examples = {
            texture_id: example
            for texture_id, example in matched_examples.items()
            if texture_id in categories_by_texture
        }
        if len(matched_examples) < 2:
            return []
        ids = sorted(matched_examples)
        placeholders = ",".join("?" for _ in ids)
        parameters = (release_id, *ids)
        support: dict[tuple[str, str], set[str]] = {}
        for texture_id in ids:
            for category_id in categories_by_texture.get(texture_id, ()):
                safe_category_id = _safe_catalog_text(category_id)
                if safe_category_id:
                    support.setdefault(("category", safe_category_id), set()).add(
                        texture_id,
                    )
        association_rows = catalog.connection.execute(
            f"""SELECT a.texture_id,et.name AS entity_type,r.name AS role,
                       a.usage_context
                FROM texture_entity_associations a
                JOIN textures t ON t.id=a.texture_id
                JOIN entities e ON e.id=a.entity_id
                JOIN entity_types et ON et.id=e.entity_type_id
                JOIN texture_roles r ON r.id=a.role_id
                WHERE t.game_id=? AND a.texture_id IN ({placeholders})
                  AND a.confirmation_status='confirmed'
                  AND e.confirmation_status='confirmed'
                ORDER BY a.texture_id,a.entity_id,a.role_id,a.usage_context
                LIMIT 201""",
            parameters,
        ).fetchall()
        for row in association_rows:
            texture_id = row["texture_id"]
            for kind, raw in (
                ("entity_type", row["entity_type"]),
                ("role", row["role"]),
                ("usage_context", row["usage_context"]),
            ):
                value = _safe_catalog_text(raw)
                if value:
                    support.setdefault((kind, value), set()).add(texture_id)

        versions = catalog.connection.execute(
            f"""SELECT v.texture_id,v.classification,v.dump_organization,
                       replacement_location,workflow_status
                FROM texture_file_versions v
                JOIN textures t ON t.id=v.texture_id
                WHERE t.game_id=? AND v.texture_id IN ({placeholders})
                  AND v.classification_status='confirmed'
                  AND v.workflow_status='confirmed'
                ORDER BY v.texture_id,v.id LIMIT 201""",
            parameters,
        ).fetchall()
        for row in versions:
            texture_id = row["texture_id"]
            location_value = (
                row["replacement_location"]
                if row["classification"] == "replacement"
                else row["dump_organization"]
                if row["classification"] == "original" else ""
            )
            value = _safe_catalog_text(location_value)
            if value and value.casefold() not in {"unknown", "unspecified"}:
                support.setdefault(("file_location", value), set()).add(texture_id)

        lod_rows = catalog.connection.execute(
            f"""SELECT DISTINCT a.texture_id
                FROM texture_entity_associations a
                JOIN textures t ON t.id=a.texture_id
                JOIN entities e ON e.id=a.entity_id
                JOIN entity_types et ON et.id=e.entity_type_id
                WHERE t.game_id=? AND a.texture_id IN ({placeholders})
                  AND a.confirmation_status='confirmed'
                  AND e.confirmation_status='confirmed'
                  AND et.name='LOD family' COLLATE NOCASE
                LIMIT 201""",
            parameters,
        ).fetchall()
        for row in lod_rows:
            support.setdefault(("lod_family", "member"), set()).add(row["texture_id"])

        suggestions = []
        for (kind, value), texture_ids in support.items():
            if len(texture_ids) < 2:
                continue
            suggestions.append({
                "kind": kind,
                "value": value,
                "support_count": len(texture_ids),
                "evidence": (
                    f"Shared confirmed metadata across {len(texture_ids)} strongly "
                    "matching examples from this exact release."
                ),
                "status": "suggested",
            })
        return sorted(
            suggestions,
            key=lambda item: (-item["support_count"], item["kind"], item["value"].casefold()),
        )[:self.max_candidates]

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
